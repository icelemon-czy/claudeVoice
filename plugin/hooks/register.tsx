import { atom, read, update } from 'claude-code'
import type { Register } from 'claude-code'

import type { CallState } from '../types'

const call = atom({ plugin: 'claudevoice', key: 'call' } as const, null as CallState | null)

// Run the daemon from the published release (portable; the plugin loads from a cache dir
// that has no repo pyproject, so `uv run --project <plugin root>` would fail).
const RELEASE = 'git+https://github.com/icelemon-czy/claudeVoice@v0.1.0'
const uvx = (...args: string[]) => ['uvx', '--from', RELEASE, 'claudevoice', ...args]

let startingAt = 0          // ms; grace window while uvx fetches + the daemon connects
const START_GRACE_MS = 90000

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const home = await $.env.get('HOME')
    const sid = await $.session.id()
    const statusPath = `${home}/.local/state/claudevoice/${sid}/status.json`

    const poll = async () => {
      const now = await $.clock.now()
      let live = false
      let phase = 'absent'
      let pending = 0
      try {
        const d = JSON.parse(await $.fs.read(statusPath))
        const age = now / 1000 - (d.at ?? 0)
        // fresh heartbeat required: a killed daemon leaves a stale 'running' record
        live = (d.phase === 'running' || d.phase === 'connecting')
          && !d.ended && age >= -5 && age < 30
        phase = d.phase
        pending = d.pending ?? 0
        if (live) startingAt = 0
      } catch { /* absent */ }
      if (!live && startingAt && now - startingAt < START_GRACE_MS) phase = 'starting'
      await update($, call, () => ({ live, phase, pending }))
    }
    await poll()
    $.clock.every(1500, poll)
    return next(e)
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const state = await read($, call)
    const { Box, Button, Text } = $.ui.resolve(e)

    const hangup = (
      <Button
        key="hangup"
        label="挂断"
        onPress={async () => {
          startingAt = 0
          try {
            await $.process.run(uvx('stop'))
          } catch (err) {
            $.ui.toast(`挂断失败: ${String(err)}`)
          }
        }}
      />
    )

    if (state && state.live) {
      return (
        <Box>
          <Text color="green">🎙 通话中</Text>
          <Text dimColor> 待办 {state.pending} </Text>
          {hangup}
        </Box>
      )
    }
    if (state && state.phase === 'starting') {
      return (
        <Box>
          <Text dimColor>🎙 启动中…</Text>
          {hangup}
        </Box>
      )
    }

    return (
      <Box>
        <Button
          key="call"
          label="🎙 语音通话"
          onPress={async () => {
            startingAt = await $.clock.now()
            await update($, call, () => ({ live: false, phase: 'starting', pending: 0 }))
            try {
              // Pass the session's messaging credentials explicitly so the daemon can bind
              // its relay regardless of how spawn treats the inherited environment.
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
                      $.ui.toast(`语音启动: ${piece.text.slice(0, 120)}`)
                    }
                  }
                } catch (err) {
                  $.ui.toast(`语音启动失败: ${String(err)}`)
                  startingAt = 0
                }
              })()
            } catch (err) {
              $.ui.toast(`语音启动失败: ${String(err)}`)
              startingAt = 0
            }
          }}
        />
      </Box>
    )
  })
}