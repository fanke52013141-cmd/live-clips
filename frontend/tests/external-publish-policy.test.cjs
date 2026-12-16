// Render the real posting pages with both account types configured; never contact a provider.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const path = require('node:path')
const React = require('react')
const { loadTs } = require('./load-ts.cjs')

const src = path.resolve(__dirname, '../src')
const ui = loadTs('ui/index.tsx', { 'react-dom': require('react-dom'), antd: {}, './ac.css': {} }, src)

async function mount(t, page, enabled) {
  const { Window } = await import('happy-dom')
  const window = new Window({ url: 'http://localhost/' })
  const globals = { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true }
  const restore = Object.fromEntries(Object.keys(globals).map(k => [k, Object.getOwnPropertyDescriptor(globalThis, k)]))
  Object.assign(globalThis, globals)
  const root = require('react-dom/client').createRoot(document.body.appendChild(document.createElement('div')))
  t.after(async () => {
    await React.act(async () => root.unmount())
    window.close()
    for (const [k, desc] of Object.entries(restore)) {
      if (desc) Object.defineProperty(globalThis, k, desc)
      else delete globalThis[k]
    }
  })
  const calls = []
  const config = { configured: true, external_publish_enabled: enabled, user: 'fixture' }
  const clips = [{ id: 'c1', title: '本地视频' }]
  const projectApi = {
    getProject: async () => ({ clips }),
    getClips: async () => clips,
    startClipExport: async (pid, cid, body) => { calls.push(['export', pid, cid, body.preset]); return { job_id: 'j1' } },
    getExportJob: async () => ({ status: 'completed' }),
    downloadExport: async (pid, id) => calls.push(['download', pid, id]),
  }
  const api = {
    getConfig: async () => config,
    profiles: async () => { calls.push(['profiles']); return { profiles: [{ username: 'fixture', connected_platforms: ['youtube'] }] } },
    start: async () => calls.push(['publish']),
    records: async () => ({ external_publish_enabled: enabled, records: [{ request_id: 'previous', status: 'scheduled', title: '昨天的排期' }] }),
    cancel: async (pid, id) => calls.push(['cancel', pid, id]),
  }
  const Page = loadTs('pages/' + page + '.tsx', {
    '../analytics/studio': {}, '../analytics/observer': {},
    '../features/studio/api': {}, '../utils/externalLinks': {}, '../ui': ui,
    '../i18n': { default: { language: 'zh' }, t: key => key, getLocale: () => 'zh-CN' },
    'react-i18next': { useTranslation() {} },
    'react-router-dom': {
      useParams: () => ({ id: 'p1', clipId: 'c1' }), useLocation: () => ({ search: '' }),
      useNavigate: () => () => {}, useSearchParams: () => [new URLSearchParams(), () => {}],
    },
    '../services/api': { projectApi },
    '../publish/bilibiliApi': { bilibiliApi: api }, '../publish/uploadPostApi': { uploadPostApi: api },
    '../publish/coverApi': { coverApi: { get: async () => ({ ok: true, url: '/fixture.png' }), start: async () => calls.push(['cover']) } },
  }, src).default
  await React.act(async () => root.render(React.createElement(Page)))
  const button = text => [...document.querySelectorAll('button')].find(b => b.textContent === text)
  return { calls, button, body: document.body }
}

test('disabled publishing keeps local aspect selection and MP4 download without profile access', async t => {
  const { calls, button, body } = await mount(t, 'PublishClipPage', false)
  assert.match(body.textContent, /服务器未开启对外发布/)
  assert.ok(!button('开始发布') && !button('定时') && !button('去设置'))
  await React.act(async () => button('9:16').click())
  await React.act(async () => {
    button('下载成片').click()
    await new Promise(resolve => setTimeout(resolve, 1100))
  })
  assert.deepEqual(calls, [['export', 'p1', 'c1', 'douyin'], ['download', 'p1', 'j1']])
})

test('a direct visit to the weekly planner cannot schedule without server permission', async t => {
  const { calls, button, body } = await mount(t, 'PublishWeekPage', false)
  assert.match(body.textContent, /服务器未开启对外发布/)
  assert.ok(!button('确认排期') && button('查看发布记录'))
  assert.deepEqual(calls, [])
})

test('already scheduled items can still be cancelled when the server is local-only', async t => {
  const { calls, button, body } = await mount(t, 'PublishListPage', false)
  assert.match(body.textContent, /昨天的排期/)
  assert.ok(!button('排这一周'))
  await React.act(async () => button('取消排期').click())
  assert.deepEqual(calls, [['cancel', 'p1', 'previous']])
})

test('explicit opt-in keeps posting and scheduling controls', async t => {
  const { calls, button } = await mount(t, 'PublishClipPage', true)
  assert.ok(button('开始发布') && button('下载成片'))
  await React.act(async () => button('定时').click())
  assert.ok(button('排期发布'))
  assert.deepEqual(calls, [['profiles']])
})
