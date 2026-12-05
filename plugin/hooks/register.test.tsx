import { expect, test } from 'claude-code/testing'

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

const stubs = (on: any, fsRead: () => any, stateValue: any = null) => {
  on('session.start', (_: any, e: any) => ({ cwd: e.cwd }))
  on('env.get', () => ({ value: '/Users/test' }))
  on('session.id', () => ({ value: 'sid-test' }))
  on('fs.read', fsRead)
  on('clock.now', () => ({ value: 2000000 }))
  on('clock.every', () => ({ value: undefined }))
  on('state.get', () => ({ value: { value: stateValue, version: 0 } }))
  on('state.set', () => ({ value: { isSet: true, version: 1 } }))
}

test('idle band shows the call button on desktop', async ($, on) => {
  stubs(on, () => { throw new Error('status absent') })
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  const btn = await ui.find({ type: 'Button' })
  expect(btn).toBeTruthy()
  await ui.unmount()
})

test('stale heartbeat reads idle even when phase is running', async ($, on) => {
  // a killed daemon left phase 'running' with an old heartbeat (at=1000s, now=2000s)
  stubs(on, () => ({ value: JSON.stringify({ phase: 'running', at: 1000, pending: 0 }) }))
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  const hangup = await ui.find({ type: 'Button', text: /挂断/ })
  expect(hangup).toBeFalsy()                    // must NOT show the in-call hangup button
  const call = await ui.find({ type: 'Button' })
  expect(call).toBeTruthy()                     // shows the idle call button instead
  await ui.unmount()
})

test('monitor pane renders stats and a call button', async ($, on) => {
  const stats = {
    live: true, phase: 'running', pending: 2, heard: 7, relays: 3,
    relay: 'live', model: 'qwen-audio-3.0-realtime-plus', voice: 'longanqian',
  }
  stubs(on, () => ({ value: JSON.stringify({
    phase: 'running', at: 2000, pending: 2, heard_count: 7, relay_count: 3,
    relay: 'live', model: 'qwen-audio-3.0-realtime-plus', voice: 'longanqian',
  }) }), stats)
  on('command.register', () => ({ value: { command: 'voice-monitor' } }))
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  const ui = await $.ui.mount({
    plugin: 'claudevoice', component: 'Pane', requestId: 'claudevoice-monitor', surface: 'desktop',
    props: { title: '🎙 claudeVoice 监控', isFocused: false, bodyColumns: 40,
             placement: 'dock', scroll: { offset: 0, bodyRows: 20 }, view: {} },
  })
  const title = await ui.find({ type: 'Text', text: /监控/ })
  expect(title).toBeTruthy()
  const btn = await ui.find({ type: 'Button' })
  expect(btn).toBeTruthy()
  await ui.unmount()
})