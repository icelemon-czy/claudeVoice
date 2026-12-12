import { atom, read, update } from 'claude-code'
import type { Register } from 'claude-code'

import type { CallState } from '../types'

const call = atom({ plugin: 'claudevoice', key: 'call' } as const, null as CallState | null, {
  shape: 'call-3',
})

const PANE = 'claudevoice-monitor'
const RELEASE = 'git+https://github.com/icelemon-czy/claudeVoice@v0.1.3'
const uvx = (...args: string[]) => ['uvx', '--from', RELEASE, 'claudevoice', ...args]
// The bracket keeps the pattern from matching the command line that runs it.
const DAEMON = 'claudevoice star[t]'
const pkill = (sig: string) => ['pkill', sig, '-f', DAEMON]
const pgrep = () => ['pgrep', '-f', DAEMON]
const START_GRACE_MS = 90_000
const SETTLE_MS = 1_200     // how long a daemon gets to close after being asked to
const TERM_GRACE_MS = 3_000
const FAILURE = /error|failed|missing|refused|traceback|cannot|busy|already|找不到|失败|无法/i
// Opt-in: "CLAUDEVOICE_AUTO_START=1" in ~/.config/claudevoice/.env (or the real environment)
// makes every new session start its call on its own.
const ENV_FILE = '.config/claudevoice/.env'

let callActive = false
let activeDir = ''          // session dir of the running daemon found by the poll
let activeRecord: any = null // its status.json, to tell that call from a later one in the same dir
let currentSid = ''
let stateRoot = ''
let liveStream: any = null  // the child this session spawned, while it runs
let hungUpStream: any = null
let spawnStartedAt = 0
let startWarned = false
let startCancelled = false
let hangingUp = false       // a hang-up is under way: the poll leaves the band alone until it ends
let pollNow: (() => Promise<void>) | null = null

const EMPTY: CallState = {
  live: false, phase: 'absent', pending: 0, heard: 0, relays: 0, relay: '', model: '', voice: '',
  orphaned: false,
}

const startCall = async ($: any) => {
  if (callActive || hangingUp) return       // a second press while one is coming up: ignore
  callActive = true
  startCancelled = false
  startWarned = false
  hungUpStream = null
  spawnStartedAt = await $.clock.now()
  await update($, call, s => ({ ...(s ?? EMPTY), live: true, phase: 'starting' }))
  try {
    const env: Record<string, string> = { ...(await $.process.hookEnv()) }
    const sock = await $.env.get('CLAUDE_CODE_MESSAGING_SOCKET')
    const tok = await $.env.get('CLAUDE_CODE_MESSAGING_TOKEN')
    if (sock) env.CLAUDE_CODE_MESSAGING_SOCKET = sock
    if (tok) env.CLAUDE_CODE_MESSAGING_TOKEN = tok
    // When the button was pressed. A hang-up that lands before the daemon exists is this
    // call's, so the daemon must not take it for an old call's history.
    env.CLAUDEVOICE_STARTED_AT = String(spawnStartedAt / 1000)
    if (startCancelled) {                  // hung up while the environment was being read
      callActive = false
      await update($, call, s => ({ ...(s ?? EMPTY), live: false, phase: 'absent' }))
      return
    }
    const stream = $.process.spawn({ argv: uvx('start'), env })
    liveStream = stream
    void (async () => {
      let tail = ''
      let told = false
      try {
        for await (const piece of stream) {
          if (piece.stream !== 'stderr') continue
          tail = (tail + piece.text).slice(-400)
          if (!told && FAILURE.test(piece.text)) {
            told = true
            $.ui.toast(`语音: ${piece.text.trim().slice(0, 160)}`)
          }
        }
        const ended = await stream.result
        if (!told && ended.code !== 0 && hungUpStream !== stream) {
          const how = ended.signal ? `信号 ${ended.signal}` : `退出码 ${ended.code}`
          $.ui.toast(`语音异常退出（${how}）${tail.trim() ? `: ${tail.trim().slice(-160)}` : ''}`)
        }
      } catch (err) {
        if (hungUpStream !== stream) $.ui.toast(`语音启动失败: ${String(err)}`)
      } finally {
        // Only while this is still the call on screen: a newer one owns the band otherwise.
        if (liveStream === stream) {
          liveStream = null
          callActive = false
          // A hang-up in progress paints the band itself when it has checked the result.
          if (!hangingUp) {
            await update($, call, s => ({ ...(s ?? EMPTY), live: false, phase: 'absent' }))
          }
        }
      }
    })()
  } catch (err) {
    callActive = false
    $.ui.toast(`语音启动失败: ${String(err)}`)
    await update($, call, s => ({ ...(s ?? EMPTY), live: false, phase: 'absent' }))
  }
}

type Found = { dir: string; record: any; state: CallState }

// The running call, wherever its status lives. A daemon outlives a Claude restart, but the
// new session has a new id, so every session directory under the state root is looked at.
const findCall = async ($: any, now: number): Promise<Found> => {
  try {
    const entries = await $.fs.list(stateRoot)
    for (const ent of entries) {
      if (ent.kind !== 'dir') continue
      try {
        const d = JSON.parse(await $.fs.read(`${stateRoot}/${ent.name}/status.json`))
        const age = now / 1000 - (d.at ?? 0)
        const live = (d.phase === 'running' || d.phase === 'connecting')
          && !d.ended && age >= -5 && age < 30
        if (live) {
          return {
            dir: `${stateRoot}/${ent.name}`,
            record: d,
            state: {
              live: true, phase: d.phase, pending: d.pending ?? 0,
              heard: d.heard_count ?? 0, relays: d.relay_count ?? 0,
              relay: d.relay ?? '', model: d.model ?? '', voice: d.voice ?? '',
              orphaned: ent.name !== currentSid,
            },
          }
        }
      } catch { /* no status in this dir */ }
    }
  } catch { /* state root absent */ }
  return { dir: '', record: null, state: { ...EMPTY } }
}

const poll = async ($: any) => {
  if (hangingUp) return
  const now = await $.clock.now()
  const found = await findCall($, now)
  activeDir = found.dir
  activeRecord = found.record
  const s = found.state
  const fileLive = found.dir !== ''
  // A child that has just been hung up is no longer a call, even if its watcher has not
  // wound down yet: the hang-up checks what is left and paints the result itself.
  const live = (callActive && liveStream !== hungUpStream) || fileLive
  if (callActive && !fileLive && !startWarned && now - spawnStartedAt >= START_GRACE_MS) {
    // A start that never produced a status: something is running that nobody can
    // hear. Say so, and keep the hang-up button there to end it.
    startWarned = true
    $.ui.toast('语音启动已超过 90 秒仍无状态：后台可能卡住，可按「挂断」强制结束。')
  }
  s.live = live
  s.phase = !live ? 'absent' : (fileLive ? s.phase : 'starting')
  await update($, call, () => s)
}

// What is really still running, whatever the state files say: a process whose command
// line says "claudevoice start".
const anythingLeft = async ($: any) => {
  try {
    const ps = await $.process.run(pgrep())
    return ps.exitCode === 0
  } catch {
    return true                         // could not look: go on as if something were there
  }
}

// A daemon that was killed could not write its own end. Close its record, or the file
// would keep the band in a call until the heartbeat goes stale.
const closeRecord = async ($: any, dir: string, seen: any, hungUpAt: number) => {
  try {
    const d = JSON.parse(await $.fs.read(`${dir}/status.json`))
    if (d.phase !== 'running' && d.phase !== 'connecting') return
    // Only the call we hung up on — never a later one that took the same directory.
    const ours = seen ? d.pid === seen.pid : (d.started_at ?? 0) <= hungUpAt
    if (!ours) return
    const at = (await $.clock.now()) / 1000
    await $.fs.write(`${dir}/status.json`,
      JSON.stringify({ ...d, phase: 'ended', at, ended: { reason: 'ui', ended_at: at } }))
  } catch { /* nothing to close */ }
}

const stopCall = async ($: any) => {
  if (hangingUp) return
  callActive = false
  startCancelled = true
  const child = liveStream
  if (child) hungUpStream = child
  const dir = activeDir
  const record = activeRecord
  const known = Boolean(child) || Boolean(dir)
  const hungUpAt = (await $.clock.now()) / 1000
  hangingUp = true
  // The band says what is happening and keeps saying it until the result has been
  // checked: a status file that has not caught up yet must not flip it back to 通话中.
  await update($, call, s => ({ ...(s ?? EMPTY), live: true, phase: 'hanging-up' }))
  try {
    // 1. Ask the daemon the band found to end itself. A file write: no network, no CLI.
    if (dir) {
      try {
        await $.fs.write(`${dir}/control.json`,
          JSON.stringify({ command: 'stop', at: hungUpAt, reason: 'ui' }))
      } catch { /* the CLI and the hard stop below do not need it */ }
    }
    // 2. End the child this session started: a call still coming up is named by no file.
    try { await child?.return?.() } catch { /* already gone */ }
    // 3. Give it a moment to close, then look at what is really left.
    await $.clock.sleep(SETTLE_MS)
    if (!callActive && !(await anythingLeft($))) {
      if (dir) await closeRecord($, dir, record, hungUpAt)
      $.ui.toast(known ? '已挂断' : '没有正在进行的通话')
      return
    }
    // 4. Still there: the CLI hangs up every call on the machine and escalates by itself.
    try {
      await $.process.run(uvx('stop'),
        { env: await $.process.hookEnv(), timeoutMs: 20000 })
    } catch { /* uvx could not run (offline, unresolved): the hard stop below does it */ }
    // 5. Hard stop for whatever is still named "claudevoice start" — unless a new call began.
    if (!callActive && await anythingLeft($)) {
      await $.process.run(pkill('-TERM'))
      await $.clock.sleep(TERM_GRACE_MS)
      if (!callActive) await $.process.run(pkill('-KILL'))
    }
    if (callActive) return              // a new call began meanwhile: it owns the band now
    const left = await anythingLeft($)
    if (!left && dir) await closeRecord($, dir, record, hungUpAt)
    $.ui.toast(left ? '挂断失败：语音进程仍在运行，请再按一次「挂断」' : '已挂断')
  } catch (err) {
    $.ui.toast(`挂断失败: ${String(err)}`)
  } finally {
    hangingUp = false
    try { await pollNow?.() } catch { /* the next tick paints it */ }
  }
}

const openMonitor = async ($: any) => {
  await $.ui.open({ id: PANE, title: '🎙 claudeVoice 监控' })
}

// Whether this session should start its call by itself: CLAUDEVOICE_AUTO_START=1 in the
// .env snapshot, or the real environment. A missing or unreadable file is simply "off".
// Parsed the same dumb way config.py parses it: KEY=VALUE, one layer of quotes, no export.
const autoStartOn = async ($: any, home: string): Promise<boolean> => {
  try {
    const text = await $.fs.read(`${home}/${ENV_FILE}`)
    for (const line of String(text).split('\n')) {
      const trimmed = line.trim()
      if (!trimmed || trimmed.startsWith('#') || !trimmed.includes('=')) continue
      const eq = trimmed.indexOf('=')
      const name = trimmed.slice(0, eq).trim()
      if (name !== 'CLAUDEVOICE_AUTO_START') continue
      let value = trimmed.slice(eq + 1).trim()
      if (value.includes('  #')) value = value.split('  #', 1)[0].trim()
      if (value.length >= 2 && value[0] === value.slice(-1) && (value[0] === '"' || value[0] === "'")) {
        value = value.slice(1, -1)
      }
      if (value.trim() !== '' && value.trim() !== '0') return true
    }
  } catch { /* no file: the normal case */ }
  const v = await $.env.get('CLAUDEVOICE_AUTO_START')
  return typeof v === 'string' && v.trim() !== '' && v.trim() !== '0'
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({ name: 'voice-monitor', description: 'Open the claudeVoice call monitor pane' })
    const home = await $.env.get('HOME')
    currentSid = await $.session.id()
    stateRoot = `${home}/.local/state/claudevoice`
    pollNow = () => poll($)
    await pollNow()
    $.clock.every(1500, pollNow)
    // Opt-in auto-call: a session that opens with the switch on starts its own call,
    // unless one is already live (a daemon that outlived the previous session).
    if (await autoStartOn($, home) && !callActive) {
      void startCall($)
    }
    return next(e)
  })

  on('command.run', { command: 'voice-monitor' }, async $ => {
    await openMonitor($)
    return { text: 'claudeVoice monitor pane opened.' }
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text, Button } = $.ui.resolve(e)
    const s = (await read($, call)) ?? EMPTY
    const hanging = s.phase === 'hanging-up'
    const stateLabel = hanging ? '◌ 挂断中…'
      : !s.live ? '○ 空闲' : (s.phase === 'running' ? '● 通话中' : '◐ 接通中')
    return (
      <Box flexDirection="column">
        <Text bold>🎙 claudeVoice 监控</Text>
        <Text color={hanging ? 'yellow' : s.live ? 'green' : undefined}>状态: {stateLabel}</Text>
        <Text dimColor>模型: {s.model || '—'}</Text>
        <Text dimColor>音色: {s.voice || '—'}</Text>
        <Text dimColor>relay: {s.relay || '—'}</Text>
        <Text>已听 {s.heard} 句  ·  派活 {s.relays} 次  ·  待办 {s.pending}</Text>
        {s.orphaned && <Text color="yellow">⚠ 旧会话的通话，relay 可能已断——建议挂断后重开</Text>}
        {!hanging && (s.live
          ? <Button key="pane-hangup" label="⏹ 挂断" onPress={() => stopCall($)} />
          : <Button key="pane-call" label="🎙 开始通话" onPress={() => startCall($)} />)}
      </Box>
    )
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const state = await read($, call)
    const { Box, Button, Text } = $.ui.resolve(e)
    const monitor = <Button key="monitor" label="📊" onPress={() => openMonitor($)} />

    if (state && state.live) {
      if (state.phase === 'hanging-up') {
        return (
          <Box>
            <Text color="yellow">◌ 挂断中…</Text>
            <Text dimColor>  </Text>
            {monitor}
          </Box>
        )
      }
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
