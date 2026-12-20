const { test } = require('node:test')
const assert = require('node:assert/strict')
const React = require('react')
const path = require('path')
const { loadTs } = require('./load-ts.cjs')

test('task cards select the corresponding inline details and refresh the current project', async () => {
  const { Window } = await import('happy-dom')
  const window = new Window({ url: 'http://localhost/' })
  const names = ['window', 'document', 'navigator', 'HTMLElement', 'IS_REACT_ACT_ENVIRONMENT']
  const saved = names.map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)])
  for (const [name, value] of Object.entries({ window, document: window.document, navigator: window.navigator, HTMLElement: window.HTMLElement, IS_REACT_ACT_ENVIRONMENT: true })) {
    Object.defineProperty(globalThis, name, { value, configurable: true, writable: true })
  }
  const h = React.createElement
  const { act } = React
  const calls = []
  const records = [
    { id: 'first', project_id: 'p1', status: 'running', progress: 42, message: 'First task', updatedAt: '2026-01-01T00:00:00Z' },
    { id: 'second', project_id: 'p1', status: 'failed', progress: 70, message: 'Second task', error: 'Failure details', updatedAt: '2026-01-02T00:00:00Z' },
    { id: 'cancelled', project_id: 'p1', status: 'cancelled', progress: 10, message: 'Cancelled task', updatedAt: '2026-01-03T00:00:00Z' },
    { id: 'other', project_id: 'p2', status: 'completed', progress: 100 },
  ]
  const component = loadTs('ProjectTaskManager.tsx', {
    antd: {
      Button: ({ children, onClick }) => h('button', { onClick }, children),
      Modal: { confirm() {} }, Pagination: () => null, Progress: () => null,
      message: { success() {} },
    },
    '@ant-design/icons': { ExclamationCircleOutlined: () => null, ReloadOutlined: () => null },
    'react-i18next': { useTranslation() {} },
    '../i18n': { t: key => key, getLocale: () => 'en' },
    '../hooks/useTaskStatus': { useTaskStatus: () => ({ tasks: records, loading: false, loadProjectTasks: id => calls.push(id) }) },
  }, path.resolve(__dirname, '../src/components')).ProjectTaskManager
  const { createRoot } = require('react-dom/client')
  const host = document.createElement('div')
  document.body.appendChild(host)
  const root = createRoot(host)
  try {
    await act(async () => root.render(h(component, { projectId: 'p1' })))
    assert.equal(host.querySelectorAll('.stitch-task-item').length, 3)
    assert.match(host.querySelectorAll('.stitch-task-item')[2].textContent, /已取消/)
    assert.match(host.querySelector('.stitch-task-detail').textContent, /first/)
    await act(async () => host.querySelectorAll('.stitch-task-item')[1].click())
    assert.match(host.querySelector('.stitch-task-detail').textContent, /second/)
    assert.match(host.querySelector('.stitch-task-detail').textContent, /Failure details/)
    assert.equal(host.querySelectorAll('.stitch-task-item')[1].getAttribute('aria-pressed'), 'true')
    await act(async () => host.querySelector('.stitch-task-heading button').click())
    assert.deepEqual(calls, ['p1'])
  } finally {
    await act(async () => root.unmount())
    window.close()
    for (const [name, descriptor] of saved) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor)
      else delete globalThis[name]
    }
  }
})
