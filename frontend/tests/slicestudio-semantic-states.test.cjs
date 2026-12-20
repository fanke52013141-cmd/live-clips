const assert = require('node:assert/strict')
const { test } = require('node:test')
const path = require('node:path')
const React = require('react')
const { createRoot } = require('react-dom/client')
const { createInstance } = require('i18next')
const { loadTs } = require('./load-ts.cjs')

const { act, createElement: h } = React
const desc = ({ children }) => h('dl', null, children)
desc.Item = ({ label, children }) => h('div', null, h('dt', null, label), h('dd', null, children))
const wrap = ({ children }) => h('div', null, children)
const form = () => null
form.useForm = () => [Object.create(null)]
form.Item = wrap
const modal = () => null
modal.useModal = () => [{ confirm() {} }, null]
const ui = {
  Alert: ({ type, message, description, action }) => h('div', { role: 'alert', 'data-tone': type }, message, description, action),
  Button: ({ children, disabled, loading, onClick }) => h('button', { disabled: disabled || loading, onClick }, children),
  Card: ({ children, title, extra }) => h('section', null, title, extra, children),
  Descriptions: desc,
  Empty: ({ description }) => h('p', null, description),
  Form: form,
  Modal: modal,
  Space: wrap,
  Spin: () => h('div', { role: 'status' }, 'loading'),
  Tag: ({ children, color }) => h('span', { 'data-tone': color }, children),
  Input: Object.assign(() => null, { TextArea: () => null }),
  Checkbox: () => null, InputNumber: () => null, Select: () => null, Switch: () => null, Table: () => null,
  message: { error() {}, success() {}, warning() {} },
}
const transcript = {
  engine: 'test', model: 'fixture', word_level: true, hotwords: [],
  sentences: [{ text: '上一份逐字稿', start_ms: 1000, end_ms: 2000 }],
  words: [{ text: '上一份', start_ms: 1000, end_ms: 1500 }],
}
const defaultApi = {
  platforms: async () => ({}),
  artifacts: async () => [],
  candidates: async () => [],
  task: async () => null,
  transcript: async () => null,
  signals: async () => null,
  materials: async () => [],
  waveform: async () => null,
  artifactFileUrl: () => '#clip',
}

async function mount(page, api, run, lang = 'zh') {
  const i18n = createInstance()
  await i18n.init({
    resources: { [lang]: { translation: require('../src/i18n/locales/' + lang + '.json') } },
    lng: lang,
    fallbackLng: false,
    keySeparator: false,
    nsSeparator: false,
  })
  const { Window } = await import('happy-dom')
  const win = new Window({ url: 'http://localhost/' })
  const bindings = { window: win, document: win.document, IS_REACT_ACT_ENVIRONMENT: true }
  const previous = Object.fromEntries(Object.keys(bindings).map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]))
  for (const [key, value] of Object.entries(bindings)) {
    Object.defineProperty(globalThis, key, { value, configurable: true, writable: true })
  }
  const host = win.document.body.appendChild(win.document.createElement('div'))
  const root = createRoot(host)
  try {
    const file = path.resolve(__dirname, '../src/pages', page + '.tsx')
    const Component = loadTs(file, {
      __globals: { window: win, document: win.document },
      antd: ui,
      'react-i18next': { useTranslation: () => ({ t: i18n.t.bind(i18n) }) },
      'react-router-dom': { useNavigate: () => () => {}, useLocation: () => ({ search: '' }) },
      '../services/studioApi': { studioApi: { ...defaultApi, ...api }, fmtMs: String, candidateOrigin: () => 'production' },
      '../components/StudioProjectRoute': { StudioStageLinks: () => null, studioPath: () => '#project' },
      '../components/StudioTimelinePanel': { default: () => null, __esModule: true },
      '../features/studio/StudioCandidateTable': { default: () => null, __esModule: true },
    }).default
    const render = (pid = 'project-fixture') => act(async () => {
      // Production's StudioProjectRoute scope is keyed to the active project ID.
      root.render(h(Component, { key: pid, pid, projects: [], refreshProjects() {} }))
    })
    await render()
    const button = (name) => [...host.querySelectorAll('button')].find(el => el.textContent === name)
    await run(host, button, render)
  } finally {
    await act(async () => { root.unmount() })
    win.close()
    for (const key of Object.keys(bindings)) {
      if (previous[key]) Object.defineProperty(globalThis, key, previous[key])
      else delete globalThis[key]
    }
  }
}

test('failed transcript read exposes retry instead of false empty; a successful empty response is empty', async () => {
  let reads = 0
  await mount('StudioTranscriptPage', {
    transcript: async () => {
      if (++reads === 1) throw Error('HTTP 503')
      return null
    },
  }, async (host, button) => {
    assert.equal(host.querySelector('[role=alert][data-tone=error]')?.textContent.includes('无法加载逐字稿'), true)
    assert.doesNotMatch(host.textContent, /暂无转写/)
    await act(async () => { button('重试').click() })
    assert.equal(reads, 2)
    assert.equal(host.querySelector('[role=alert]'), null)
    assert.match(host.textContent, /暂无转写/)
  })
})

test('refresh preserves last transcript and words during a failed request, then retries in place', async () => {
  let reads = 0
  let fail
  const pending = new Promise((_, reject) => { fail = reject })
  await mount('StudioTranscriptPage', {
    transcript: async () => {
      switch (++reads) {
        case 1: return transcript
        case 2: return pending
        default: return { ...transcript, sentences: [{ ...transcript.sentences[0], text: '更新后的逐字稿' }] }
      }
    },
  }, async (host, button) => {
    await act(async () => { button('显示词级时间戳').click() })
    await act(async () => { button('刷新逐字稿').click() })
    assert.equal(button('刷新逐字稿').disabled, true)
    assert.match(host.textContent, /上一份逐字稿/)
    await act(async () => { fail(Error('HTTP 503')) })
    assert.match(host.textContent, /保留上次加载的内容/)
    assert.match(host.textContent, /上一份逐字稿/)
    assert.match(host.textContent, /词级时间戳（1）/)
    await act(async () => { button('重试').click() })
    assert.equal(reads, 3)
    assert.match(host.textContent, /更新后的逐字稿/)
    assert.doesNotMatch(host.textContent, /上一份逐字稿|无法加载逐字稿/)
  })
})

test('switching projects never applies a late transcript response from the old project', async () => {
  let complete
  const pending = new Promise((resolve) => { complete = resolve })
  await mount('StudioTranscriptPage', {
    transcript: (pid) => pid === 'project-fixture' ? pending : Promise.resolve(null),
  }, async (host, _button, render) => {
    await render('another-project')
    assert.match(host.textContent, /暂无转写/)
    await act(async () => { complete(transcript) })
    assert.doesNotMatch(host.textContent, /上一份逐字稿/)
  })
})

for (const [name, defects, expected, warn] of [
  ['missing receipt', undefined, '未检测', false],
  ['unreadable receipt', [{}], '检测结果不可读', true],
  ['failed scan', [{ type: 'scan_failed' }], '扫描失败', true],
  ['failed scan with separate warning', [{ type: 'scan_failed' }, { type: 'no_dialogue_captions' }], '扫描失败对白字幕缺失', true],
  ['clean scan', [], '未发现缺陷', false],
  ['found defect at time zero', [{ type: 'black', start_s: 0 }], '黑屏 0 秒', true],
]) {
  test(`render readout: ${name} remains distinguishable`, async () => {
    const meta = defects === undefined ? {} : { selfcheck: { defects } }
    await mount('StudioRenderPage', {
      artifacts: async () => [{ id: 'clip', candidate_id: 'candidate', kind: 'mp4', meta }],
    }, async host => {
      const scan = [...host.querySelectorAll('dt')].find(el => el.textContent === '缺陷扫描').nextElementSibling
      assert.equal(scan.textContent, expected)
      assert.equal(!!scan.querySelector('[data-tone=green]'), name === 'clean scan')
      assert.equal(!!scan.querySelector('[data-tone=red], [data-tone=orange]'), warn)
      assert.doesNotMatch(scan.textContent, /undefined|scan_failed/)
    })
  })
}

test('cancelled review and render stay neutral even if the last progress was successful', async () => {
  const makeTask = kind => async () => ({ id: 'run', kind, status: 'cancelled', progress: { done: 2, total: 2, message: '上一个步骤完成' } })
  await mount('StudioReviewPage', { task: makeTask('analyze') }, async host => {
    assert.equal(host.querySelector('[role=alert][data-tone=info]').textContent, '任务已取消')
    assert.equal(host.querySelector('[role=alert][data-tone=success]'), null)
    assert.doesNotMatch(host.textContent, /上一个步骤完成|cancelled/)
  })
  await mount('StudioRenderPage', { task: makeTask('render') }, async host => {
    const tag = [...host.querySelectorAll('[data-tone]')].find(el => el.textContent === '任务已取消')
    assert.equal(tag?.dataset.tone, 'default')
    assert.doesNotMatch(host.textContent, /上一个步骤完成|cancelled/)
  })
})


test('new SliceStudio states and actions use the selected locale, including interpolated defect times', async () => {
  await mount('StudioReviewPage', {
    task: async () => ({ id: 'run', kind: 'analyze', status: 'cancelled' }),
  }, async host => {
    assert.match(host.textContent, /Task canceled/)
  }, 'en')
  await mount('StudioRenderPage', {
    artifacts: async () => [{ id: 'clip', candidate_id: 'candidate', kind: 'mp4', meta: { selfcheck: { defects: [
      { type: 'black', start_s: 1.5 },
      { type: 'scan_failed' },
    ] } } }],
  }, async host => {
    const scan = [...host.querySelectorAll('dt')].find(el => el.textContent === 'Defect scan').nextElementSibling
    assert.equal(scan.textContent, 'Black screen at 1.5 sScan failed')
  }, 'en')
  await mount('StudioTranscriptPage', {
    transcript: async () => { throw Error('HTTP 503') },
  }, async (host, button) => {
    assert.match(host.textContent, /Could not load the transcript/)
    assert.ok(button('Retry'))
  }, 'en')
})
