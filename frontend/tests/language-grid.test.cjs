const { test } = require('node:test')
const assert = require('node:assert/strict')
const path = require('node:path')
const React = require('react')
const { loadTs } = require('./load-ts.cjs')

test('language grid and header selector share the session preference when storage is unavailable', async () => {
  const { Window } = await import('happy-dom')
  const window = new Window({ url: 'http://localhost/' })
  const names = ['window', 'document', 'navigator', 'HTMLElement', 'IS_REACT_ACT_ENVIRONMENT']
  const saved = names.map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)])
  for (const [name, value] of Object.entries({ window, document: window.document, navigator: window.navigator, HTMLElement: window.HTMLElement, IS_REACT_ACT_ENVIRONMENT: true })) {
    Object.defineProperty(globalThis, name, { value, configurable: true, writable: true })
  }
  const h = React.createElement
  const { act } = React
  const fakeI18n = {
    language: 'en', use() { return this }, init() {}, t: key => key, on() {},
    async changeLanguage(value) { this.language = value },
  }
  const globals = { window, document: window.document, navigator: window.navigator, localStorage: { getItem() { throw Error('denied') }, setItem() { throw Error('denied') } } }
  const i18n = loadTs('index.ts', { __globals: globals, i18next: { __esModule: true, default: fakeI18n }, 'react-i18next': { initReactI18next: {} } }, path.resolve(__dirname, '../src/i18n'))
  const mocks = {
    '../i18n': i18n,
    'react-i18next': { useTranslation() {} },
    '../ui': { Section: ({ title, children }) => h('section', null, h('h2', null, title), children) },
    antd: { Select: ({ value, onChange, options }) => h('select', { value, onChange: e => onChange(e.target.value) }, options.map(option => h('option', { key: option.value, value: option.value }, option.label))) },
    '@ant-design/icons': { GlobalOutlined: () => null },
  }
  const dir = path.resolve(__dirname, '../src/components')
  const Grid = loadTs('LanguageGrid.tsx', mocks, dir).default
  const Select = loadTs('LanguageSelect.tsx', mocks, dir).default
  const { createRoot } = require('react-dom/client')
  const host = document.createElement('div')
  document.body.appendChild(host)
  const root = createRoot(host)
  try {
    await act(async () => root.render(h(React.Fragment, null, h(Select), h(Grid))))
    assert.equal(host.querySelectorAll('.stitch-language-grid button').length, 9)
    assert.equal(host.querySelector('select').value, 'system')
    const english = [...host.querySelectorAll('.stitch-language-grid button')].find(button => button.textContent.includes('English'))
    await act(async () => english.click())
    assert.equal(host.querySelector('select').value, 'en')
    assert.equal(english.getAttribute('aria-pressed'), 'true')
    await act(async () => {
      host.querySelector('select').value = 'ja'
      host.querySelector('select').dispatchEvent(new window.Event('change', { bubbles: true }))
    })
    const japanese = [...host.querySelectorAll('.stitch-language-grid button')].find(button => button.textContent.includes('日本語'))
    assert.equal(japanese.getAttribute('aria-pressed'), 'true')
    assert.equal(i18n.getLanguagePreference(), 'ja')
  } finally {
    await act(async () => root.unmount())
    window.close()
    for (const [name, descriptor] of saved) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor)
      else delete globalThis[name]
    }
  }
})
