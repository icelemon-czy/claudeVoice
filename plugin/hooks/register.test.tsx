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