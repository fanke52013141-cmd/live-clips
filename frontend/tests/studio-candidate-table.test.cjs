const { test } = require('node:test')
const assert = require('node:assert/strict')
const path = require('node:path')
const React = require('react')
const { loadTs } = require('./load-ts.cjs')

test('candidate list exposes every field and the same row action across viewport changes', async () => {
  const { Window } = await import('happy-dom')
  const window = new Window({ url: 'http://localhost/' })
  const changes = new window.EventTarget()
  let width = 390
  window.matchMedia = (query) => {
    const threshold = Number(query.match(/max-width: (\d+)px/)?.[1])
    return {
      matches: width <= threshold,
      addEventListener: changes.addEventListener.bind(changes),
      removeEventListener: changes.removeEventListener.bind(changes),
    }
  }

  const globals = { window, document: window.document, navigator: window.navigator, HTMLElement: window.HTMLElement, IS_REACT_ACT_ENVIRONMENT: true }
  const saved = Object.keys(globals).map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)])
  for (const [key, value] of Object.entries(globals)) {
    Object.defineProperty(globalThis, key, { value, configurable: true, writable: true })
  }

  const h = React.createElement
  const { act } = React
  const Component = loadTs(path.resolve(__dirname, '../src/features/studio/StudioCandidateTable.tsx'), {
    __globals: globals,
    './studio-candidate-table.css': {},
    antd: {
      Empty: () => h('p', null, 'empty fixture'),
      Table: ({ rowKey, columns, dataSource }) => h('table', null,
        h('thead', null, h('tr', null, columns.map((col) => h('th', { key: col.title }, col.title)))),
        h('tbody', null, dataSource.map((row) => h('tr', { key: row[rowKey] }, columns.map((col) =>
          h('td', { key: col.title }, col.render(undefined, row))))))),
    },
  }).default
  const host = document.createElement('div')
  document.body.appendChild(host)
  const root = require('react-dom/client').createRoot(host)
  const selected = []
  const reason = '跨行完整说明，不隐藏，不截断。'.repeat(10)
  const rows = [
    { id: 'first', rank_score: 0, title: '片段甲', reason },
    { id: 'second', rank_score: null, title: '片段乙', reason: null },
  ]
  const columns = [
    { title: '分', width: 110, render: (row) => row.rank_score },
    { title: '标题', compact: 'heading', render: (row) => row.title },
    { title: '理由', compact: 'wide', render: (row) => row.reason },
    { title: '操作', compact: 'wide', render: (row) => h('button', { onClick: () => selected.push(row.id) }, '采纳') },
  ]
  const render = (candidates) => act(() => root.render(h(Component, { columns, candidates })))
  const viewport = (next) => act(() => { width = next; changes.dispatchEvent(new window.Event('change')) })

  try {
    await render(rows)
    const compactRows = host.querySelectorAll('.studio-review-candidate-fields')
    assert.equal(compactRows.length, 2)
    assert.equal(host.querySelector('table'), null)
    assert.deepEqual(Array.from(compactRows[0].querySelectorAll('dt'), (el) => el.textContent), ['标题', '分', '理由', '操作'])
    assert.deepEqual(Array.from(compactRows[0].querySelectorAll('dd'), (el) => el.textContent), ['片段甲', '0', reason, '采纳'])
    assert.equal(compactRows[1].querySelector('.is-wide dd').textContent, '—')
    await act(() => compactRows[1].querySelector('button').click())

    await viewport(960)
    assert.equal(host.querySelector('.studio-review-candidate-fields'), null)
    assert.deepEqual(Array.from(host.querySelectorAll('th'), (el) => el.textContent), ['分', '标题', '理由', '操作'])
    await act(() => host.querySelector('tbody tr button').click())
    assert.deepEqual(selected, ['second', 'first'])

    await viewport(390)
    assert.equal(host.querySelectorAll('.studio-review-candidate-fields').length, 2)
    await render([])
    assert.equal(host.textContent, 'empty fixture')
  } finally {
    await act(() => root.unmount())
    window.close()
    for (const [key, descriptor] of saved) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor)
      else delete globalThis[key]
    }
  }
})
