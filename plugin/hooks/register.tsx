import { atom, read, update } from 'claude-code'
import type { Register } from 'claude-code'

import type { CallState } from '../types'

const call = atom({ plugin: 'claudevoice', key: 'call' } as const, null as CallState | null)

const repoOf = (root: string) => root.replace(/\/plugin\/?$/, '')

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const home = await $.env.get('HOME')
    const sid = await $.session.id()
    const statusPath = `${home}/.local/state/claudevoice/${sid}/status.json`

    const poll = async () => {
      try {
        const d = JSON.parse(await $.fs.read(statusPath))
        const live = (d.phase === 'running' || d.phase === 'connecting') && !d.ended
        await update($, call, () => ({ live, phase: d.phase, pending: d.pending ?? 0 }))
      } catch {
        await update($, call, () => ({ live: false, phase: 'absent', pending: 0 }))
      }
    }
    await poll()
    $.clock.every(1500, poll)
    return next(e)
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const state = await read($, call)
    const { Box, Button, Text } = $.ui.resolve(e)
    const repo = repoOf($.plugin.root)

    if (state && state.live) {
      return (
        <Box>
          <Text color="green">🎙 通话中</Text>
          <Text dimColor> 待办 {state.pending} </Text>
          <Button
            key="hangup"
            label="挂断"
            onPress={async () => {
              await $.process.run(['uv', 'run', '--project', repo, 'claudevoice', 'stop'])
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
          onPress={() => {
            const stream = $.process.spawn({
              argv: ['uv', 'run', '--project', repo, 'claudevoice', 'start'],
            })
            void (async () => {
              for await (const _piece of stream) { /* keep the child alive */ }
            })()
          }}
        />
      </Box>
    )
  })
}