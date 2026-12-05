import { expect, test } from 'claude-code/testing'

const BAND = {
  plugin: 'claudevoice',
  component: 'AbovePrompt',
  props: { hasSurvey: false },
} as const

test('idle band shows the call button on desktop', async ($, on) => {
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('env.get', () => ({ value: '/Users/test' }))
  on('session.id', () => ({ value: 'sid-test' }))
  on('fs.read', () => { throw new Error('status absent') })
  on('clock.every', () => ({ value: () => {} }))
  on('state.get', () => ({ value: { value: null, version: 0 } }))
  on('state.set', () => ({ value: { version: 1 } }))

  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  const btn = await ui.find({ type: 'Button' })
  expect(btn).toBeTruthy()
  await ui.unmount()
})

test('stale heartbeat reads idle even when phase is running', async ($, on) => {
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('env.get', () => ({ value: '/Users/test' }))
  on('session.id', () => ({ value: 'sid-test' }))
  // a killed daemon left phase 'running' with an old heartbeat (at=1000s, now=2000s)
  on('fs.read', () => ({ value: JSON.stringify({ phase: 'running', at: 1000, pending: 0 }) }))
  on('clock.now', () => ({ value: 2000000 }))
  on('clock.every', () => ({ value: () => {} }))
  on('state.get', () => ({ value: { value: null, version: 0 } }))
  on('state.set', () => ({ value: { version: 1 } }))

  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  const hangup = await ui.find({ type: 'Button', text: /挂断/ })
  expect(hangup).toBeFalsy()                    // must NOT show the in-call hangup button
  const call = await ui.find({ type: 'Button' })
  expect(call).toBeTruthy()                     // shows the idle call button instead
  await ui.unmount()
})