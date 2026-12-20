const { test } = require('node:test')
const assert = require('node:assert/strict')
const path = require('node:path')
const React = require('react')
const { loadTs } = require('./load-ts.cjs')

test('inline feedback stays local until send and clears the draft after success', async () => {
  const { Window } = await import('happy-dom')
  const window = new Window({ url: 'http://localhost/' })
  const names = ['window', 'document', 'navigator', 'HTMLElement', 'IS_REACT_ACT_ENVIRONMENT']
  const saved = names.map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)])
  for (const [name, value] of Object.entries({ window, document: window.document, navigator: window.navigator, HTMLElement: window.HTMLElement, IS_REACT_ACT_ENVIRONMENT: true })) {
    Object.defineProperty(globalThis, name, { value, configurable: true, writable: true })
  }
  const h = React.createElement
  const { act, useState } = React
  const submissions = []
  const events = []
  const ui = {
    Btn: ({ children, onClick }) => h('button', { type: 'button', onClick }, children),
    Dialog: () => null,
    Icon: { External: () => null },
    Section: ({ title, description, children }) => h('section', null, h('h2', null, title), h('p', null, description), children),
    Segmented: ({ value, onChange, options }) => h('div', null, options.map(option => h('button', { key: option.value, type: 'button', 'aria-pressed': value === option.value, onClick: () => onChange(option.value) }, option.label))),
  }
  const feedback = {
    FEEDBACK_DISCUSSIONS_URL: '', FEEDBACK_ISSUES_URL: '',
    collectLlmContext: async () => ({ llm_provider: 'fixture' }),
    resolveFeedbackSurvey: async () => null,
    trackFeedbackOpened: () => events.push('opened'), trackFeedbackDismissed: () => events.push('dismissed'),
    submitFeedback: async data => { submissions.push(data); return { ok: true } },
  }
  const Feedback = loadTs('FeedbackDialog.tsx', {
    '../i18n': { t: value => value }, 'react-i18next': { useTranslation() {} },
    antd: { message: { warning() {}, success() {}, info() {} } }, '../ui': ui,
    '../analytics/feedback': feedback,
    '../analytics/lifecycle': { getRuntimeInfo: () => ({ version: 'dev', os: 'test', arch: 'test' }) },
    '../utils/externalLinks': { openExternalLink() {} },
  }, path.resolve(__dirname, '../src/components')).default
  function Wrapper() {
    const [open, setOpen] = useState(false)
    return h(Feedback, { inline: true, open, onActivate: () => setOpen(true), onClose: () => setOpen(false), context: { source: 'settings' } })
  }
  const { createRoot } = require('react-dom/client')
  const host = document.createElement('div')
  document.body.appendChild(host)
  const root = createRoot(host)
  try {
    await act(async () => root.render(h(Wrapper)))
    assert.equal(submissions.length, 0)
    const area = host.querySelector('textarea')
    await act(async () => {
      area.dispatchEvent(new window.MouseEvent('mousedown', { bubbles: true }))
      await Promise.resolve()
    })
    assert.deepEqual(events, ['opened'])
    const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set
    await act(async () => { setter.call(area, 'Example feedback'); area.dispatchEvent(new window.Event('input', { bubbles: true })) })
    assert.equal(submissions.length, 0)
    const clear = [...host.querySelectorAll('button')].find(button => button.textContent === '清空')
    await act(async () => { clear.click(); await Promise.resolve() })
    assert.equal(area.value, '')
    assert.equal(submissions.length, 0)
    await act(async () => { area.dispatchEvent(new window.MouseEvent('mousedown', { bubbles: true })); await Promise.resolve() })
    await act(async () => { setter.call(area, 'Example feedback'); area.dispatchEvent(new window.Event('input', { bubbles: true })) })
    const send = [...host.querySelectorAll('button')].find(button => button.textContent === '发送')
    await act(async () => { send.click(); await Promise.resolve() })
    assert.equal(submissions.length, 1)
    assert.equal(submissions[0].text, 'Example feedback')
    assert.equal(area.value, '')
  } finally {
    await act(async () => root.unmount())
    window.close()
    for (const [name, descriptor] of saved) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor)
      else delete globalThis[name]
    }
  }
})
