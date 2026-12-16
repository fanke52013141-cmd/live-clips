const { test } = require('node:test')
const assert = require('node:assert/strict')
const path = require('node:path')
const React = require('react')
const { loadTs } = require('./load-ts.cjs')
const h = React.createElement
const t = (key, args = {}) => key.replace(/\{\{(\w+)\}\}/g, (_, name) => args[name] ?? name)
const ui = {
  Btn: ({ children, disabled, onClick, loading }) => h('button', { disabled: disabled || loading, onClick }, children),
  Dialog: ({ open, title, description, children, footer }) => open && h('div', { role: 'dialog' }, title, description, children, footer),
  ProgressLine: () => h('progress'),
  fmtDuration: String,
  StatusDot: ({ label }) => h('span', null, label),
  Icon: { Play: () => null, Trash: () => null, Refresh: () => null },
}

async function inPage(run) {
  const { Window } = await import('happy-dom')
  const window = new Window({ url: 'http://localhost/' })
  const values = { window, document: window.document, navigator: window.navigator, IS_REACT_ACT_ENVIRONMENT: true }
  const saved = Object.fromEntries(Object.keys(values).map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]))
  for (const [key, value] of Object.entries(values)) Object.defineProperty(globalThis, key, { value, configurable: true, writable: true })
  const { createRoot } = require('react-dom/client')
  const host = document.createElement('div')
  document.body.appendChild(host)
  const root = createRoot(host)
  const visits = [], posts = [], revocations = []
  const mocks = {
    'react-i18next': { useTranslation: () => ({ t }) },
    'react-router-dom': { useNavigate: () => page => visits.push(page) },
    '../../ui': ui,
    '../../i18n': { t },
    '../../services/api': { default: { post: async (url, body, options) => {
      posts.push({ url, body, options })
      if (posts.length === 1) throw new Error('响应丢失')
      return { project_id: 'p1', draft_id: 'manual-1' }
    } } },
    './api': { studioApi: { source: pid => '/studio/' + pid + '/source' }, errorText: err => err.message },
    __globals: { window, document, FormData: window.FormData, URL: {
      createObjectURL: file => 'blob:' + file.name, revokeObjectURL: url => revocations.push(url),
    } },
  }
  const render = view => React.act(async () => root.render(view))
  const click = async node => { assert.ok(node); await React.act(async () => node.click()) }
  const button = label => [...host.querySelectorAll('button')].find(node => node.textContent === label)
  const metadata = async (duration) => {
    const video = host.querySelector('video')
    Object.defineProperty(video, 'duration', { value: duration, configurable: true })
    await React.act(async () => video.dispatchEvent(new window.Event('loadedmetadata')))
    return video
  }
  const Panel = loadTs(path.resolve(__dirname, '../src/features/studio/ManualClipPanel.tsx'), mocks).default
  try {
    await run({ host, mocks, Panel, window, visits, posts, revocations, click, button, render, metadata })
  } finally {
    await React.act(async () => root.unmount())
    window.close()
    for (const [key, descriptor] of Object.entries(saved)) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor)
      else delete globalThis[key]
    }
  }
}

test('local manual upload: input, preview controls, retry and navigate only to the real editor', async () => {
  await inPage(async ({ host, Panel, window, visits, posts, revocations, click, button, render, metadata }) => {
    await render(h(Panel))
    assert.equal(host.querySelector('input'), null)
    await click(button('本地手剪 · 无需模型'))
    const pick = async file => {
      const input = host.querySelector('input[type=file]')
      Object.defineProperty(input, 'files', { value: [file], configurable: true })
      await React.act(async () => input.dispatchEvent(new window.Event('change', { bubbles: true })))
    }
    await pick(new window.File([], 'empty.mp4'))
    assert.equal(button('创建草稿并编辑').disabled, true)
    assert.match(host.textContent, /请选择非空/)
    await pick(new window.File(['synthetic'], '静音 测试.mp4'))
    const video = await metadata(5)
    assert.equal(video.getAttribute('src'), 'blob:静音 测试.mp4')
    assert.match(host.textContent, /已选 5 秒/)
    video.currentTime = 2
    await click(button('当前位置设为入点'))
    video.currentTime = 1
    await click(button('当前位置设为出点'))
    assert.equal(button('创建草稿并编辑').disabled, true)
    assert.match(host.textContent, /起止无效/)
    video.currentTime = 4.5
    await click(button('当前位置设为出点'))
    assert.match(host.textContent, /已选 2.5 秒/)
    assert.equal(posts.length, 0)
    await click(button('创建草稿并编辑'))
    assert.match(host.textContent, /响应丢失/)
    await click(button('创建草稿并编辑'))
    assert.equal(posts.length, 2)
    const [{ url, body, options }, next] = posts
    assert.equal(url, '/studio/manual/import')
    assert.equal(options.retry, false)
    assert.equal(body.get('video').name, '静音 测试.mp4')
    assert.equal(body.get('title'), '静音 测试')
    assert.equal(body.get('start'), '2')
    assert.equal(body.get('end'), '4.5')
    assert.ok(body.get('idempotency_key'))
    assert.equal(body.get('idempotency_key'), next.body.get('idempotency_key'))
    assert.deepEqual(visits, ['/project/p1/studio/manual-1'])
    assert.deepEqual(revocations, ['blob:静音 测试.mp4'])
  })
})

test('existing project is not uploaded or analyzed again; invalid endpoints cannot be submitted', async () => {
  await inPage(async ({ host, Panel, visits, posts, click, button, render, metadata }) => {
    await render(h(Panel, { projectId: 'p1' }))
    await click(button('手动选段'))
    assert.equal(host.querySelector('input[type=file]'), null)
    const video = await metadata(2000)
    assert.match(video.src, /studio\/p1\/source/)
    assert.match(host.textContent, /已选 30 秒/)
    video.currentTime = 1801
    await click(button('当前位置设为出点'))
    assert.match(host.textContent, /不能超过 30 分钟/)
    assert.equal(button('创建草稿并编辑').disabled, true)
    video.currentTime = 8
    await click(button('当前位置设为出点'))
    await click(button('创建草稿并编辑'))
    await click(button('创建草稿并编辑'))
    const [{ url, body }] = posts
    assert.equal(url, '/studio/p1/manual/drafts')
    assert.equal(body.start, 0)
    assert.equal(body.end, 8)
    assert.equal('video' in body, false)
    assert.equal('url' in body, false)
    assert.deepEqual(visits, ['/project/p1/studio/manual-1'])
  })
})

test('reopening a saved manual card after remount never starts the legacy AI pipeline', async () => {
  await inPage(async ({ host, mocks, visits, render, click }) => {
    const starts = []
    const noop = () => null
    const Card = loadTs(path.resolve(__dirname, '../src/components/ProjectCard.tsx'), {
      ...mocks, '../i18n': { t }, '../ui': ui, antd: { message: {} },
      '../services/api': { projectApi: { startProcessing: async id => { starts.push(id) } } },
      '../features/studio/api': { studioApi: {} },
      './UnifiedStatusBar': { UnifiedStatusBar: noop }, './FeedbackDialog': { default: noop },
      '../features/studio/SwitchModelDialog': { default: noop },
      '../stores/useSimpleProgressStore': { useSimpleProgressStore: () => undefined },
      '../utils/externalLinks': {}, '../utils/llmFailure': { classifyLlmKeyFailure: noop, llmFailureText: noop },
      '../utils/subtitleFailure': { classifySubtitleFailure: noop },
      '../utils/timelineFailure': { classifyTimelineEmpty: noop, weakLocalTimelineFailure: noop },
      '../utils/downloadProgress': { isSourceDownloading: () => false, readDownloadProgress: () => 0 },
      '../features/studio/failureAction': { failureAction: () => ({}), isTranscriptionInstall: noop, presentedFailure: () => ({}) },
      dayjs: { default: require('dayjs') },
      'dayjs/plugin/relativeTime': { default: require('dayjs/plugin/relativeTime') },
      'dayjs/plugin/utc': { default: require('dayjs/plugin/utc') },
      'dayjs/plugin/timezone': { default: require('dayjs/plugin/timezone') },
      'dayjs/locale/zh-cn': {},
    }).default
    for (const field of ['settings', 'processing_config']) {
      const project = { id: 'p1', name: '手剪项目', status: 'pending', [field]: { manual_clip: true, studio_draft_count: 2 } }
      await render(h(Card, { project, onDelete: noop }))
      assert.match(host.textContent, /草稿 · 待导出/)
      await click(host.querySelector('.ac-project-open'))
      await render(null)
    }
    assert.deepEqual(visits, ['/project/p1', '/project/p1'])
    assert.deepEqual(starts, [])
    await render(h(Card, { project: { id: 'old', name: '旧版', status: 'pending' }, onDelete: noop }))
    assert.deepEqual(starts, ['old'])
  })
})
