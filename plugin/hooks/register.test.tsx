import { expect, mock, test } from 'claude-code/testing'

const BAND = {
  plugin: 'claudevoice',
  component: 'AbovePrompt',
  props: {
    hasSurvey: false,
    isCollapsed: false,
    isWorking: false,
    maxRows: 10,
    bodyColumns: 80,
    scroll: { offset: 0, bodyRows: 10 },
    view: {},
  },
} as const

const PANE = {
  plugin: 'claudevoice',
  component: 'Pane',
  requestId: 'claudevoice-monitor',
  surface: 'desktop',
  props: {
    title: '🎙 claudeVoice 监控',
    isFocused: false,
    bodyColumns: 40,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 20 },
    view: {},
  },
} as const

const START = { cwd: '/', surface: 'desktop', isInteractive: true } as const
const RUN_OK = {
  exitCode: 0, stdout: '{}', stderr: '', isStdoutTruncated: false, isStderrTruncated: false,
}
const ABSENT = { ...RUN_OK, exitCode: 1, stdout: '{"absent":true}' }

type Stubs = {
  /** What `status.json` holds; throws when there is none. */
  status?: (seen: any) => any
  /** The session directories under the state root. */
  sessions?: any[]
  /** What `claudevoice stop` answers. */
  run?: any
  /** What the spawned daemon does: yields its output, returns how it ended. */
  child?: () => AsyncGenerator<any, any>
  /** What `pgrep` finds: true = a "claudevoice start" process is still there. One answer per look; the last one repeats. */
  left?: boolean | boolean[]
  /** The .env snapshot text; a string is returned as the file's content. */
  envFile?: string
  /** The real environment: only the names listed answer anything. */
  env?: Record<string, string>
}

// Stubs everything the band touches and keeps what a test needs to look at: the files
// it wrote, the commands it ran, the toasts it raised, the children it spawned.
const stubs = (on: any, opts: Stubs = {}) => {
  const seen = {
    writes: [] as any[], runs: [] as string[], toasts: [] as string[], spawns: [] as any[],
  }
  const clock = mock.clock(on, { now: 2_000_000 })      // 2000 s: a heartbeat at 2000 is fresh
  const leftQueue = Array.isArray(opts.left) ? [...opts.left] : [opts.left ?? false]
  on('session.start', (_: any, e: any) => ({ cwd: e.cwd }))
  on('command.register', () => ({ value: { command: 'voice-monitor' } }))
  on('env.get', (_: any, e: any) => {
    const value = opts.env ? opts.env[e.name] : (e.name === 'HOME' ? '/Users/test' : undefined)
    return { value }
  })
  on('session.id', () => ({ value: 'sid-test' }))
  on('fs.list', () => ({ value: opts.sessions ?? [{ name: 'sid-test', kind: 'dir' }] }))
  on('fs.read', (_: any, e: any) => {
    // status.json is a file: once the mod has rewritten it, that is what it holds.
    const written = seen.writes.filter((w: any) => w.path === e.path).pop()
    if (written) return { value: written.text }
    if (opts.envFile !== undefined && e.path.endsWith('/.config/claudevoice/.env')) {
      return { value: opts.envFile }
    }
    if (opts.status) return opts.status(seen)
    throw new Error('status absent')
  })
  on('fs.write', (_: any, e: any) => {
    seen.writes.push(e)
    return { value: { isSet: true, version: 1 } }
  })
  // State goes through the kit's own layer: that is what draws the readers again.
  on('state.get', (_: any, e: any, next: any) => next(e))
  on('state.set', (_: any, e: any, next: any) => next(e))
  on('process.hookEnv', () => ({ value: { CLAUDE_CODE_SESSION_ID: 'sid-test' } }))
  on('process.run', (_: any, e: any) => {
    seen.runs.push(e.argv.join(' '))
    if (e.argv[0] !== 'pgrep') return { value: opts.run ?? RUN_OK }
    const left = leftQueue.length > 1 ? leftQueue.shift() : leftQueue[0]
    return { value: { ...RUN_OK, exitCode: left ? 0 : 1 } }
  })
  on('process.spawn', async function* (_: any, e: any) {
    seen.spawns.push(e)
    if (!opts.child) return { value: { code: 0, signal: null } }
    const child = opts.child()
    let step = await child.next()
    while (!step.done) {
      yield step.value
      step = await child.next()
    }
    return { value: step.value }
  })
  on('ui.toast', (_: any, e: any) => {
    seen.toasts.push(e.text)
    return { value: undefined }
  })
  return { ...seen, clock }
}

const running = (extra: Record<string, unknown> = {}) =>
  () => ({ value: JSON.stringify({ phase: 'running', at: 2000, pending: 1, ...extra }) })

const stopRun = (runs: string[]) => runs.find(r => /^uvx .* claudevoice stop$/.test(r))
const signalled = (runs: string[], sig: string) =>
  runs.includes(`pkill ${sig} -f claudevoice star[t]`)
const anyKill = (runs: string[]) => runs.some(r => r.startsWith('pkill'))

test('idle band shows the call button on desktop', async ($, on) => {
  stubs(on)
  await $.session.start(START)
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  const btn = await ui.find({ type: 'Button' })
  expect(btn).toBeTruthy()
  await ui.unmount()
})

test('stale heartbeat reads idle even when phase is running', async ($, on) => {
  // a killed daemon left phase 'running' with an old heartbeat (at=1000s, now=2000s)
  stubs(on, { status: () => ({ value: JSON.stringify({ phase: 'running', at: 1000, pending: 0 }) }) })
  await $.session.start(START)
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  const hangup = await ui.find({ type: 'Button', text: /挂断/ })
  expect(hangup).toBeFalsy()                    // must NOT show the in-call hangup button
  const call = await ui.find({ type: 'Button' })
  expect(call).toBeTruthy()                     // shows the idle call button instead
  await ui.unmount()
})

test('monitor pane renders stats and a call button', async ($, on) => {
  stubs(on, { status: running({
    pending: 2, heard_count: 7, relay_count: 3, relay: 'live',
    model: 'qwen-audio-3.0-realtime-plus', voice: 'longanqian',
  }) })
  await $.session.start(START)
  const ui = await $.ui.mount(PANE)
  const title = await ui.find({ type: 'Text', text: /监控/ })
  expect(title).toBeTruthy()
  const btn = await ui.find({ type: 'Button' })
  expect(btn).toBeTruthy()
  await ui.unmount()
})

test('finds a running call from a previous session (orphaned) after restart', async ($, on) => {
  // current session is sid-test, but the running daemon's status lives under old-session
  stubs(on, { status: running(), sessions: [{ name: 'old-session', kind: 'dir' }] })
  await $.session.start(START)
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  const hangup = await ui.find({ type: 'Button', text: /挂断/ })
  expect(hangup).toBeTruthy()                    // live call detected across sessions
  const warn = await ui.find({ type: 'Text', text: /旧会话/ })
  expect(warn).toBeTruthy()                      // flagged as orphaned
  await ui.unmount()
})

test('hangup asks the daemon to end itself, checks that nothing is left, and says so', async ($, on) => {
  const seen = stubs(on, { status: running() })
  await $.session.start(START)
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect(await ui.find({ key: 'hangup' })).toBeTruthy()
  const hung = ui.press({ key: 'hangup' })      // the handler waits on the clock
  await seen.clock.settle()
  expect(await ui.find({ type: 'Text', text: /挂断中/ })).toBeTruthy()
  expect(await ui.find({ key: 'hangup' })).toBeFalsy()           // nothing to press twice
  await seen.clock.advance(1200)                 // the daemon gets its moment to close
  await hung
  const control = seen.writes.find((w: any) => w.path.endsWith('/sid-test/control.json'))
  expect(control).toBeTruthy()                   // the request reached the call the band found
  expect(JSON.parse(control.text).command).toBe('stop')
  expect(stopRun(seen.runs)).toBeUndefined()     // it was gone by itself: no CLI, no kill
  expect(anyKill(seen.runs)).toBeFalsy()
  expect(seen.toasts).toEqual(['已挂断'])
  expect(await ui.find({ key: 'call' })).toBeTruthy()
  expect(await ui.find({ key: 'hangup' })).toBeFalsy()
  await ui.unmount()
})

test('hangup keeps saying so while it kills a call that did not end', async ($, on) => {
  // Nothing ends the daemon: it is still there after the request and after the CLI, so
  // the mod signals and kills whatever is named "claudevoice start".
  const seen = stubs(on, { status: running(), run: ABSENT, left: [true, true, false] })
  await $.session.start(START)
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  const hung = ui.press({ key: 'hangup' })
  await seen.clock.settle()
  await seen.clock.advance(1500)                 // the look after the request; a poll lands here too
  await seen.clock.settle()
  // The status file still says "running": the band must not flip back to 通话中.
  expect(await ui.find({ type: 'Text', text: /挂断中/ })).toBeTruthy()
  expect(await ui.find({ key: 'hangup' })).toBeFalsy()
  expect(stopRun(seen.runs)).toBeDefined()
  expect(signalled(seen.runs, '-TERM')).toBeTruthy()
  await seen.clock.advance(3000)                 // the grace before the kill
  await hung
  expect(signalled(seen.runs, '-KILL')).toBeTruthy()
  expect(seen.toasts).toEqual(['已挂断'])         // nothing is left, and the record was closed
  const closed = seen.writes.find((w: any) => w.path.endsWith('/sid-test/status.json'))
  expect(JSON.parse(closed.text).phase).toBe('ended')
  expect(await ui.find({ key: 'call' })).toBeTruthy()
  await ui.unmount()
})

test('hangup says so when the call is still there afterwards', async ($, on) => {
  const seen = stubs(on, { status: running(), run: ABSENT, left: true })
  await $.session.start(START)
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  const hung = ui.press({ key: 'hangup' })
  await seen.clock.settle()
  await seen.clock.advance(1200)
  await seen.clock.settle()
  await seen.clock.advance(3000)
  await hung
  expect(seen.toasts.some(t => t.includes('挂断失败'))).toBeTruthy()
  // The band follows the status file again: the call is still there to hang up.
  expect(await ui.find({ key: 'hangup' })).toBeTruthy()
  await ui.unmount()
})

test('hang up while the call is still coming up ends the child this session started', async ($, on) => {
  // No status file yet, so nothing on disk names the call: only the mod can end what it spawned.
  const seen = stubs(on, {
    child: async function* () {
      await seen.clock.sleep(60_000)             // the daemon runs until the test lets it go
      return { code: null, signal: 'SIGTERM' }
    },
  })
  await $.session.start(START)
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await ui.press({ key: 'call' })
  expect(seen.spawns).toHaveLength(1)
  expect(await ui.find({ key: 'hangup' })).toBeTruthy()       // 接通中, with a way out
  const hung = ui.press({ key: 'hangup' })      // waits on the child: the test lets it go
  await seen.clock.settle()
  expect(await ui.find({ type: 'Text', text: /挂断中/ })).toBeTruthy()
  await seen.clock.advance(60_000)
  await seen.clock.settle()
  await seen.clock.advance(1200)                 // the look after the child ended
  await hung
  expect(stopRun(seen.runs)).toBeUndefined()     // nothing was left: no CLI, no kill
  expect(anyKill(seen.runs)).toBeFalsy()
  expect(seen.toasts).toEqual(['已挂断'])         // ending it on purpose is not a failure
  expect(await ui.find({ key: 'call' })).toBeTruthy()
  await ui.unmount()
})

test('the monitor pane shows the hang-up in progress and offers nothing to press', async ($, on) => {
  const seen = stubs(on, { status: running(), left: true })
  await $.session.start(START)
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ key: 'pane-hangup' })).toBeTruthy()
  const hung = ui.press({ key: 'pane-hangup' })
  await seen.clock.settle()
  expect(await ui.find({ type: 'Text', text: /挂断中/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button' })).toBeFalsy()
  await seen.clock.advance(1200)
  await seen.clock.settle()
  await seen.clock.advance(3000)
  await hung
  expect(await ui.find({ key: 'pane-hangup' })).toBeTruthy()  // it is still there: say so, offer it again
  await ui.unmount()
})

test('a start that never reaches a status says so and keeps the way out', async ($, on) => {
  const seen = stubs(on, {
    child: async function* () {
      await seen.clock.sleep(600_000)
      return { code: null, signal: 'SIGKILL' }
    },
  })
  await $.session.start(START)
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await ui.press({ key: 'call' })
  expect(seen.toasts).toEqual([])
  await seen.clock.advance(90_000)
  expect(seen.toasts.some(t => t.includes('90 秒'))).toBeTruthy()
  expect(await ui.find({ key: 'hangup' })).toBeTruthy()
  await ui.unmount()
})

test('a start that fails says why and returns the band to idle', async ($, on) => {
  const seen = stubs(on, {
    child: async function* () {
      yield { stream: 'stderr', text: "找不到扬声器设备 'AirPods'（没连接？）\n" }
      return { code: 1, signal: null }
    },
  })
  await $.session.start(START)
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await ui.press({ key: 'call' })
  expect(seen.spawns).toHaveLength(1)
  expect(seen.spawns[0].env.CLAUDEVOICE_STARTED_AT).toBe('2000')   // when the button was pressed
  expect(seen.toasts.some(t => t.includes('找不到扬声器'))).toBeTruthy()
  expect(await ui.find({ key: 'call' })).toBeTruthy()
  expect(await ui.find({ key: 'hangup' })).toBeFalsy()
  await ui.unmount()
})

test('auto-start off: a new session spawns nothing', async ($, on) => {
  const seen = stubs(on)                       // no .env file: the switch is off
  await $.session.start(START)
  expect(seen.spawns).toHaveLength(0)
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect(await ui.find({ key: 'call' })).toBeTruthy()
  await ui.unmount()
})

test('auto-start on: a new session starts its own call', async ($, on) => {
  const seen = stubs(on, {
    envFile: 'CLAUDEVOICE_AUTO_START=1\n',
    child: async function* () {
      await seen.clock.sleep(60_000)             // the daemon runs until the test lets it go
      return { code: null, signal: 'SIGTERM' }
    },
  })
  await $.session.start(START)
  await seen.clock.advance(1)                    // let the microtask chain in session.start run
  expect(seen.spawns).toHaveLength(1)          // the daemon was spawned by itself
  expect(seen.spawns[0].argv.join(' ')).toContain('claudevoice start')
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect(await ui.find({ key: 'hangup' })).toBeTruthy()   // 接通中, with a way out
  await ui.unmount()
})

test('auto-start reads the real environment too', async ($, on) => {
  const seen = stubs(on, {
    env: { CLAUDEVOICE_AUTO_START: '1' },
    child: async function* () {
      await seen.clock.sleep(60_000)
      return { code: null, signal: 'SIGTERM' }
    },
  })
  await $.session.start(START)
  await seen.clock.advance(1)
  expect(seen.spawns).toHaveLength(1)
})

test('auto-start off when the real environment says 0', async ($, on) => {
  const seen = stubs(on, { env: { CLAUDEVOICE_AUTO_START: '0' } })
  await $.session.start(START)
  expect(seen.spawns).toHaveLength(0)
})
